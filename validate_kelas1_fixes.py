"""
Regression suite — audit kelas-1 (4 fix, 2026-07-27).

Menguji EMPAT perbaikan:
  #1 Match.best_bet tidak lagi ditulis di mode no-persist (isolasi backtest bocor)
  #2 _parse_model_prob: ambil token model= TERAKHIR + inversi BTTS-No hanya utk baris legacy
  #3 get_odds_summary: pakai generasi fetch TERBARU per-market (dulu rata-rata open+close)
  #4 _XGA_LEAGUES: nama kompetisi NT diturunkan dari sumber kanonik _NT_COMPETITIONS

Jalankan: venv/bin/python -u validate_kelas1_fixes.py
"""
import sys
from types import SimpleNamespace

FAILURES: list[str] = []


def check(label: str, got, want, note: str = ""):
    ok = got == want
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}: got={got!r} want={want!r} {note}")
    if not ok:
        FAILURES.append(label)


def approx(label: str, got, want, tol=1e-6, note: str = ""):
    ok = got is not None and abs(got - want) <= tol
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}: got={got!r} want≈{want!r} {note}")
    if not ok:
        FAILURES.append(label)


# ── FIX #2 — _parse_model_prob ────────────────────────────────────────────────
def test_fix2_parse_model_prob():
    print("\nFIX #2 — _parse_model_prob (double-inversion BTTS No + token terakhir)")
    from backend.services.odds_service import _parse_model_prob

    def pred(ptype, pval, reasoning):
        return SimpleNamespace(prediction_type=ptype, prediction_value=pval, reasoning=reasoning)

    # (a) BTTS No normal — reasoning sudah per-pick (mayoritas korpus: 2660 baris).
    #     Pra-fix: di-invert → 0.393 (P(Yes)) = bug.
    p = pred("btts", "No", "Ensemble BTTS=39.3%; pick=No model=60.7% vs implied=44.1%[mkt] → edge=+16.6%")
    approx("BTTS No normal → P(No) apa adanya", _parse_model_prob(p), 0.607, 1e-9)

    # (b) BTTS No LEGACY hasil cross→No — token model= masih P(Yes), tag SESUDAHNYA.
    #     Harus tetap di-invert supaya baris lama tak jadi salah.
    p = pred("btts", "No",
             "Ensemble BTTS=58.0%; pick=Yes model=58.0% vs implied=50.0%[league] → edge=+8.0%"
             " [cross→No: BTTS Yes+Under2.5, P(1-1)=5.0%<8%]")
    approx("BTTS No legacy cross-flip → di-invert", _parse_model_prob(p), 0.42, 1e-9)

    # (c) BTTS No cross→No FORMAT BARU — model= ditulis ulang SESUDAH tag → jangan di-invert.
    p = pred("btts", "No",
             "Ensemble BTTS=58.0%; pick=Yes model=58.0% vs implied=50.0%[league] → edge=+8.0%"
             " [cross→No: BTTS Yes+Under2.5, P(1-1)=5.0%<8%; model=42.0% vs implied=50.0% → edge=-8.0%]")
    approx("BTTS No cross-flip format baru → apa adanya", _parse_model_prob(p), 0.42, 1e-9)

    # (d) BTTS Yes — tak pernah di-invert.
    p = pred("btts", "Yes", "Ensemble BTTS=61.0%; pick=Yes model=61.0% vs implied=55.0%[mkt] → edge=+6.0%")
    approx("BTTS Yes", _parse_model_prob(p), 0.61, 1e-9)

    # (e) O/U cross→Over — DUA token model=; yang otoritatif adalah yang TERAKHIR (Over).
    #     Pra-fix re.search mengambil yang pertama (P(Under) basi).
    p = pred("over_under", "Over 2.5",
             "λ_sum=2.10 ...; Under 2.5 model=58.0% vs implied=47.0% → edge=+11.0%"
             " [cross→Over: BTTS Yes+Under2.5, P(1-1)=5.0%<8%; model=42.0% vs implied=53.0% → edge=-11.0%]")
    approx("O/U cross→Over → token terakhir", _parse_model_prob(p), 0.42, 1e-9)

    # (e2) O/U LEGACY cross→Over — hanya SATU token (P(Under) pra-flip), tag sesudahnya.
    #      4 baris korpus (pra-rewrite 2026-07-03) berbentuk begini.
    p = pred("over_under", "Over 2.5",
             "λ_sum=2.10 ...; Under 2.5 model=62.8% vs implied=47.0% → edge=+15.8%"
             " [cross→Over: BTTS Yes+Under2.5, P(1-1)=5.0%<8%]")
    approx("O/U legacy cross→Over → di-invert", _parse_model_prob(p), 0.372, 1e-9)

    # (f) Market lain satu token — tak berubah.
    p = pred("asian_handicap", "Home -0.5", "AH Home -0.5 model=58.0% vs implied=52.0% → edge=+6.0%")
    approx("AH satu token", _parse_model_prob(p), 0.58, 1e-9)

    # (g) Tanpa token → None.
    check("tanpa model= → None", _parse_model_prob(pred("btts", "No", "no numbers here")), None)

    # (h) Regresi korpus nyata: hitung ulang edge BTTS-No yang punya value_bet_edge.
    import sqlite3
    conn = sqlite3.connect("football.db")
    cur = conn.cursor()
    cur.execute("""SELECT id, prediction_value, reasoning, value_bet_edge, is_value_bet, market_implied_prob
                   FROM predictions WHERE prediction_type='btts'
                   AND lower(prediction_value) LIKE '%no%'
                   AND value_bet_edge IS NOT NULL AND market_implied_prob IS NOT NULL""")
    rows = cur.fetchall()
    conn.close()
    flipped_sign = 0
    false_pos = 0
    for rid, pv, rsn, vbe, ivb, mip in rows:
        prob = _parse_model_prob(SimpleNamespace(prediction_type="btts", prediction_value=pv, reasoning=rsn))
        if prob is None:
            continue
        new_edge = prob - mip
        if (new_edge >= 0) != (vbe >= 0):
            flipped_sign += 1
        if ivb == 1 and new_edge < 0.07:
            false_pos += 1
    print(f"  [INFO] korpus BTTS-No ber-edge tersimpan: n={len(rows)}, "
          f"tanda edge berubah={flipped_sign}, ex-value-bet yang gugur={false_pos}")

    # (i) GUARD ANTI-REGRESI: parser lama vs baru di SELURUH korpus. Perubahan hanya
    #     boleh terjadi di btts (inversi buta dibuang) dan over_under (token terakhir /
    #     legacy cross→Over). Nol perubahan di 1x2/AH/EU/DC — kalau ini merah, aturan
    #     "token terakhir" meregresi market yang tak dimaksud.
    import re as _re2

    def _old_parser(p):
        m = _re2.search(r'model=(\d+\.?\d*)%', p.reasoning or '')
        if not m:
            return None
        v = float(m.group(1)) / 100.0
        if p.prediction_type == "btts" and "no" in (p.prediction_value or "").lower():
            v = 1.0 - v
        return v

    conn = sqlite3.connect("football.db")
    allrows = conn.execute(
        "SELECT prediction_type, prediction_value, reasoning FROM predictions "
        "WHERE reasoning LIKE '%model=%'").fetchall()
    conn.close()
    diff_by_type: dict[str, int] = {}
    for pt, pv, rsn in allrows:
        o = SimpleNamespace(prediction_type=pt, prediction_value=pv, reasoning=rsn)
        if _old_parser(o) != _parse_model_prob(o):
            diff_by_type[pt] = diff_by_type.get(pt, 0) + 1
    for mkt in ("1x2", "asian_handicap", "eu_handicap", "double_chance"):
        check(f"nol perubahan parser di {mkt}", diff_by_type.get(mkt, 0), 0)
    print(f"  [INFO] perubahan parser per-tipe (n={len(allrows)}): {diff_by_type}")


# ── FIX #3 — get_odds_summary generasi terbaru ────────────────────────────────
def test_fix3_ladder_not_truncated():
    """Generasi closing yang lebih PENDEK dari open tidak boleh menghapus garis ladder.
    Bandar lazim memangkas garis pinggir menjelang KO; filter per-market (bukan
    per-garis) akan membuang garis itu → `spreads`/`spreads_lines[0]` pindah dan semua
    interpolasi implied hilir bergeser. Ini tes sintetis, tak menyentuh football.db."""
    print("\nFIX #3b — ladder tidak terpotong saat generasi closing parsial")
    from datetime import datetime, timedelta
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.models.database import Base, MatchOdds
    from backend.services.odds_service import get_odds_summary

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng)()
    t0 = datetime(2026, 7, 20, 10, 0, 0)
    t1 = t0 + timedelta(hours=6)          # generasi closing, 6 jam kemudian

    def add(market, ts, *, ou=None, hcp=None, h=None, a=None, d=None):
        db.add(MatchOdds(match_id=1, source="1xbet", bookmaker="1xBet", market=market,
                         home_odds=h, draw_odds=d, away_odds=a,
                         over_under_line=ou, handicap_line=hcp, fetched_at=ts))

    # OPEN: ladder totals penuh 1.5–4.5. CLOSE: hanya 2.5 & 3.5 (harga bergerak).
    for ln, over, under in ((1.5, 1.20, 4.30), (2.5, 1.65, 2.20),
                            (3.5, 2.60, 1.45), (4.5, 4.50, 1.18)):
        add("totals", t0, ou=ln, h=over, a=under)
    for ln, over, under in ((2.5, 1.75, 2.05), (3.5, 3.00, 1.36)):
        add("totals", t1, ou=ln, h=over, a=under)
    # OPEN: spreads −1.5 & −0.5. CLOSE: hanya −0.5.
    add("spreads", t0, hcp=-1.5, h=2.90, a=1.40)
    add("spreads", t0, hcp=-0.5, h=1.90, a=1.90)
    add("spreads", t1, hcp=-0.5, h=1.95, a=1.85)
    db.commit()

    s = get_odds_summary(1, db)
    lines = sorted(x["line"] for x in (s.get("totals_lines") or []))
    check("semua garis totals bertahan (1.5-4.5)", lines, [1.5, 2.5, 3.5, 4.5])
    by_line = {x["line"]: x for x in s["totals_lines"]}
    approx("garis 2.5 pakai harga CLOSE", by_line[2.5]["over"], 1.75, 1e-6)
    approx("garis 1.5 (tak diquote ulang) pertahankan harga OPEN", by_line[1.5]["over"], 1.20, 1e-6)
    sp = sorted(x["line"] for x in (s.get("spreads_lines") or []))
    check("garis spreads bertahan (-1.5, -0.5)", sp, [-1.5, -0.5])
    approx("spreads -0.5 pakai harga CLOSE",
           next(x for x in s["spreads_lines"] if x["line"] == -0.5)["home"], 1.95, 1e-6)
    db.close()


def test_fix3_snapshot():
    print("\nFIX #3 — get_odds_summary pakai generasi fetch terbaru per-market")
    from backend.models.database import SessionLocal
    from backend.services.odds_service import get_odds_summary

    db = SessionLocal()
    try:
        # Match 22702: open 2026-06-09 15:19, close 2026-06-10 07:00 (close-batch).
        # BTTS bergerak 2.20/1.615 → 2.10/1.667 ⇒ pra-fix summary = rata-rata (2.15/1.641).
        s = get_odds_summary(22702, db)
        if not s:
            # Jangan lolos senyap: match ini adalah satu-satunya bukti multi-generasi
            # nyata di korpus; kalau hilang, tes ini kehilangan daya uji.
            check("match 22702 (multi-generasi) ada di DB", False, True)
            return
        btts = s.get("btts") or {}
        approx("BTTS home_odds = generasi CLOSE (bukan avg 2.15)", btts.get("home_odds"), 2.1, 1e-6)
        approx("BTTS away_odds = generasi CLOSE (bukan avg 1.641)", btts.get("away_odds"), 1.667, 1e-6)
        h2h = s.get("h2h") or {}
        check("h2h count = 1 baris (satu generasi)", h2h.get("count"), 1)
        spreads_lines = s.get("spreads_lines") or []
        if spreads_lines:
            approx("spreads home = CLOSE 1.975 (bukan avg 1.9875)",
                   spreads_lines[0].get("home"), 1.975, 1e-6)

        # Kontrol: match satu generasi harus TIDAK berubah perilakunya.
        import sqlite3
        conn = sqlite3.connect("football.db")
        cur = conn.cursor()
        cur.execute("""SELECT match_id FROM match_odds GROUP BY match_id
                       HAVING (julianday(max(fetched_at))-julianday(min(fetched_at)))*24*60 < 1
                       AND COUNT(*) > 5 LIMIT 1""")
        row = cur.fetchone()
        conn.close()
        if row:
            mid = row[0]
            s2 = get_odds_summary(mid, db)
            ok = bool(s2 and s2.get("h2h"))
            print(f"  [{'PASS' if ok else 'FAIL'}] kontrol match {mid} (satu generasi) tetap "
                  f"menghasilkan summary lengkap: h2h={'ada' if ok else 'HILANG'}")
            if not ok:
                FAILURES.append("kontrol satu-generasi")
    finally:
        db.close()


# ── FIX #4 — _XGA_LEAGUES kanonik ─────────────────────────────────────────────
def test_fix4_xga_leagues():
    """Tes PERILAKU (bukan teks sumber): xGA yang dikirim harus lolos ke gate BTTS
    untuk kompetisi NT kanonik, dan tetap di-null untuk liga di luar daftar."""
    print("\nFIX #4 — _XGA_LEAGUES memakai nama NT kanonik")
    import re as _re
    from backend.services.market_service import _python_select_markets

    def xga_seen(league: str) -> float | None:
        """Jalankan seleksi market dan baca kembali nilai xGA yang benar-benar dipakai
        blok BTTS (reasoning menulis 'home xGA=X.XX')."""
        res = _python_select_markets(
            poisson_data={
                "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
                "p_btts": {"yes": 55.0},
                "ou_table": {"1.5": 70.0, "2.5": 38.0, "3.5": 18.0},
                "at_table": {}, "ah_table": {}, "eu_table": {},
                "lambda_home": 1.3, "lambda_away": 1.1, "expected_margin": 0.2,
                "top_scores": [{"score": "1-0", "prob": 9.0}],
            },
            market_odds=None, h2h=[], turn1_verdict="",
            home_team="TeamA", away_team="TeamB", match_league=league,
            home_xga_pm=1.50, away_xga_pm=1.50,
            n_home_matches=20, n_away_matches=20,
        )
        m = _re.search(r'home xGA=(\d+\.\d+)', res["btts"]["reasoning"])
        return float(m.group(1)) if m else None

    # Kompetisi NT kanonik → xGA HARUS lolos (dulu di-null karena nama tak cocok).
    for nm in ("EURO", "AFC Asian Cup", "FIFA Friendlies", "CONCACAF Nations League"):
        approx(f"'{nm}' xGA dipakai (bukan di-null)", xga_seen(nm), 1.50, 1e-6)

    # Nama usang TIDAK boleh lagi memberi coverage — bukti daftar benar-benar berganti.
    for bad in ("Asian Cup", "UEFA European Championship", "International Friendlies"):
        approx(f"nama usang '{bad}' kini di-null", xga_seen(bad), 0.0, 1e-6)

    # Kontrol: liga non-xG tetap di-null; liga Understat tetap lolos.
    approx("kontrol liga tanpa coverage di-null", xga_seen("Faroe Islands Premier League"), 0.0, 1e-6)
    approx("kontrol Premier League tetap lolos", xga_seen("Premier League"), 1.50, 1e-6)


# ── FIX #1 — Match.best_bet tidak ditulis saat no-persist ─────────────────────
_DRIVER = r'''
import json, sys
sys.path.insert(0, REPO)
from backend.models.database import SessionLocal, Match
from backend.services.prediction_service import PredictionService

SENTINEL = '{"market":"SENTINEL"}'
db = SessionLocal()
# Iterasi kandidat sampai run benar-benar MENGHASILKAN best_bet — tanpa BB, tes
# no-persist lolos palsu (kode buggy menulis None, "sentinel berubah" tak teruji).
# Dulu hard-pick match terbaru → rapuh: match itu bisa saja BB-nya lahir dari jalur
# yang belakangan ditutup (kasus nyata: 22818, BB EU rescue rezim no-odds yang mati
# oleh fix kelas-2 — audit critic CELAH #1).
cands = (db.query(Match)
           .filter(Match.status == "finished", Match.best_bet.isnot(None))
           .order_by(Match.id.desc()).limit(12).all())
picked = None
for m in cands:
    mid = m.id
    orig = m.best_bet
    m.best_bet = SENTINEL
    db.commit()
    svc = PredictionService(db, model=None)
    try:
        out = svc.predict_by_match_id(mid, backtest=True, use_llm_turn1=False, persist=PERSIST)
    except Exception:
        out = {}
    db.expire_all()
    after = db.query(Match).filter(Match.id == mid).first().best_bet
    if (out or {}).get("best_bet"):
        picked = {
            "match_id": mid,
            "sentinel_intact": after == SENTINEL,
            "produced_bb": True,
            "after_is_sentinel_or_null": after == SENTINEL or after is None,
        }
        break
    # Run tanpa BB → kembalikan best_bet asli (di salinan DB) & coba kandidat lain.
    m2 = db.query(Match).filter(Match.id == mid).first()
    m2.best_bet = orig
    db.commit()
if picked is None:
    picked = {"match_id": None, "sentinel_intact": False, "produced_bb": False,
              "after_is_sentinel_or_null": False}
print("RESULT " + json.dumps(picked))
db.close()
'''


def _run_persist_probe(persist: bool) -> dict:
    """Jalankan predict di SALINAN DB (DATABASE_URL relatif cwd) lalu laporkan apakah
    sentinel di Match.best_bet selamat. Perilaku, bukan teks sumber."""
    import json as _json
    import os
    import shutil
    import subprocess
    import tempfile

    repo = os.path.dirname(os.path.abspath(__file__))
    tmp = tempfile.mkdtemp(prefix="kelas1_")
    try:
        shutil.copy(os.path.join(repo, "football.db"), os.path.join(tmp, "football.db"))
        driver = os.path.join(tmp, "driver.py")
        with open(driver, "w") as fh:
            fh.write(f"REPO = {repo!r}\nPERSIST = {persist!r}\n" + _DRIVER)
        env = dict(os.environ, PYTHONPATH=repo)
        proc = subprocess.run([sys.executable, driver], cwd=tmp, env=env,
                              capture_output=True, text=True, timeout=900)
        for line in proc.stdout.splitlines():
            if line.startswith("RESULT "):
                return _json.loads(line[7:])
        print(f"  [WARN] driver tak mengembalikan RESULT (rc={proc.returncode})")
        print("  " + (proc.stderr or "")[-500:])
        return {}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_fix1_persist_guard():
    """Tes PERILAKU: versi sebelumnya hanya mencocokkan teks sumber via inspect.getsource
    dan terbukti LULUS pada kode yang mereproduksi bug aslinya (penulisan dipindah ke
    cabang else). Sekarang benar-benar menjalankan predict di salinan DB."""
    print("\nFIX #1 — Match.best_bet tidak disentuh di mode no-persist (tes perilaku)")

    np = _run_persist_probe(persist=False)
    if not np:
        check("probe no-persist berjalan", False, True)
        return
    print(f"  (match={np['match_id']}, run menghasilkan best_bet={np['produced_bb']})")
    check("no-persist: sentinel Match.best_bet UTUH", np["sentinel_intact"], True)
    # Daya-uji: kalau run tak menghasilkan BB, tes bisa lolos palsu — kode buggy akan
    # menulis None dan sentinel tetap "berubah", tapi kita perlu run yang benar-benar
    # punya sesuatu untuk ditulis agar kontrasnya bermakna.
    check("no-persist: run memang menghasilkan BB (uji punya daya)", np["produced_bb"], True)

    ps = _run_persist_probe(persist=True)
    if not ps:
        check("probe persist berjalan", False, True)
        return
    check("kontrol persist=True: sentinel DITIMPA (jalur tulis masih hidup)",
          ps["sentinel_intact"], False)


if __name__ == "__main__":
    print("=" * 70)
    print("REGRESSION SUITE — audit kelas-1 (4 fix)")
    print("=" * 70)
    test_fix2_parse_model_prob()
    test_fix3_ladder_not_truncated()
    test_fix3_snapshot()
    test_fix4_xga_leagues()
    test_fix1_persist_guard()   # paling lambat (salin DB + 2 run predict) → terakhir
    print("\n" + "=" * 70)
    if FAILURES:
        print(f"GAGAL ({len(FAILURES)}): {FAILURES}")
        sys.exit(1)
    print("ALL PASS — kelas-1 #1..#4")
