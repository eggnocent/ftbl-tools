"""
Audit daya prediksi EDGE di korpus prediksi tersimpan.

Pertanyaan: apakah edge lebih tinggi → lebih sering menang? Kalau tidak, seluruh
mekanisme value-bet (yang memilih taruhan berdasarkan edge) berdiri di atas pasir.

KEHATI-HATIAN (sebab korpus ini punya sejarah kontaminasi, lihat CLAUDE.md):
  1. Hanya baris ber-implied RIIL — implied konstanta (AH tanpa odds → 50.0,
     BTTS → baseline liga, EU → const) menghasilkan "edge" = pct − konstanta yang
     bukan edge sama sekali. Deteksi: tag [AH-no-odds]/[const]/[league]/[base]
     di reasoning, atau match tanpa baris match_odds.
  2. Exclude window kontaminasi terdokumentasi:
     - AH pra-fix implied ladder (< 2026-06-13): edge AH = model − implied garis
       TERDALAM (bukan garis pilihan) → sampah.
     - reasoning ber-tag [cross→Over: edge salah tanda.
  3. Analisis PER MARKET — pooling menutupi pola (band edge tinggi market buruk
     bercampur band rendah market bagus → korelasi saling meniadakan).

Jalankan: venv/bin/python -u audit_edge_corpus.py [--min-n 30]
"""
import argparse
import math
import re
import sqlite3
from collections import defaultdict

CONST_TAGS = ("[AH-no-odds", "[const]", "[league]", "[base]", "implied=50.0%")
AH_LADDER_FIX = "2026-06-13"          # sebelum ini, edge AH dihitung vs garis terdalam
BAD_TAGS = ("[cross→Over",)           # edge salah tanda (fix 2026-07-03)

_EDGE = re.compile(r"edge=([+-]?\d+\.?\d*)%")
_IMPL = re.compile(r"implied=(\d+\.?\d*)%")


def load(db_path: str):
    c = sqlite3.connect(db_path)
    rows = c.execute("""
        SELECT p.prediction_type, p.reasoning, p.created_at, p.confidence,
               m.home_score, m.away_score, m.league, p.match_id,
               EXISTS(SELECT 1 FROM match_odds o WHERE o.match_id = p.match_id) has_odds,
               (SELECT a.was_correct FROM accuracy_log a
                 WHERE a.prediction_id = p.id ORDER BY a.id DESC LIMIT 1) acc
        FROM predictions p JOIN matches m ON p.match_id = m.id
        WHERE m.home_score IS NOT NULL AND p.reasoning LIKE '%edge=%'
    """).fetchall()
    c.close()
    return rows


def clean(rows):
    """Filter ke baris yang edge-nya bisa dipercaya. Return (kept, stats_buang)."""
    kept, drop = [], defaultdict(int)
    for mk, rsn, created, conf, hs, as_, league, mid, has_odds, acc in rows:
        rsn = rsn or ""
        if acc is None:
            drop["tanpa hasil evaluasi"] += 1
            continue
        if any(t in rsn for t in BAD_TAGS):
            drop["tag edge salah-tanda"] += 1
            continue
        if not has_odds:
            drop["match tanpa odds tersimpan"] += 1
            continue
        if any(t in rsn for t in CONST_TAGS):
            drop["implied konstanta"] += 1
            continue
        if mk == "asian_handicap" and (created or "") < AH_LADDER_FIX:
            drop["AH pra-fix ladder"] += 1
            continue
        m = _EDGE.search(rsn)
        if not m:
            drop["edge tak ter-parse"] += 1
            continue
        kept.append({"mk": mk, "edge": float(m.group(1)), "won": bool(acc),
                     "conf": conf, "league": league, "created": (created or "")[:10]})
    return kept, drop


def pbis(pairs):
    n = len(pairs)
    if n < 10:
        return None
    xs = [p[0] for p in pairs]
    ys = [1.0 if p[1] else 0.0 for p in pairs]
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs) / n)
    sy = math.sqrt(sum((y - my) ** 2 for y in ys) / n)
    if sx == 0 or sy == 0:
        return None
    r = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (n * sx * sy)
    t = r * math.sqrt((n - 2) / max(1e-9, 1 - r * r))
    return r, n, t


BANDS = [("<0", -1e9, 0), ("0-5", 0, 5), ("5-10", 5, 10), ("10-20", 10, 20), ("≥20", 20, 1e9)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="football.db")
    ap.add_argument("--min-n", type=int, default=15)
    args = ap.parse_args()

    raw = load(args.db)
    kept, drop = clean(raw)
    print(f"Korpus mentah: {len(raw)} baris ber-'edge='")
    for k, v in sorted(drop.items(), key=lambda x: -x[1]):
        print(f"   buang {v:>6}  — {k}")
    print(f"   DIPAKAI {len(kept):>5}  (edge dari implied pasar RIIL)\n")
    if not kept:
        print("Tidak ada baris layak audit.")
        return

    by_mk = defaultdict(list)
    for r in kept:
        by_mk[r["mk"]].append(r)

    print("KORELASI edge ↔ menang (point-biserial):")
    print(f"  {'market':<17}{'r':>8}{'n':>7}{'t':>7}   status")
    for mk, rows in sorted(by_mk.items(), key=lambda x: -len(x[1])):
        res = pbis([(r["edge"], r["won"]) for r in rows])
        if not res:
            continue
        r, n, t = res
        sig = "SIGNIFIKAN" if abs(t) > 1.96 else ("lemah" if abs(t) > 1.3 else "tak ada sinyal")
        print(f"  {mk:<17}{r:+8.3f}{n:>7}{t:+7.2f}   {'positif' if r > 0 else 'TERBALIK'} — {sig}")

    print(f"\nHIT-RATE per band edge (min n={args.min_n}):")
    for mk, rows in sorted(by_mk.items(), key=lambda x: -len(x[1])):
        cells = []
        for label, lo, hi in BANDS:
            sub = [r for r in rows if lo <= r["edge"] < hi]
            if len(sub) >= args.min_n:
                w = sum(1 for r in sub if r["won"])
                cells.append(f"{label}:{w}/{len(sub)}={w/len(sub)*100:.0f}%")
        if cells:
            print(f"  {mk:<17}" + "  ".join(cells))

    print("\nMONOTONISITAS (band ≥5% vs <0%) — apakah edge tinggi lebih baik:")
    for mk, rows in sorted(by_mk.items(), key=lambda x: -len(x[1])):
        lo_r = [r for r in rows if r["edge"] < 0]
        hi_r = [r for r in rows if r["edge"] >= 5]
        if len(lo_r) >= args.min_n and len(hi_r) >= args.min_n:
            lw = sum(1 for r in lo_r if r["won"]) / len(lo_r) * 100
            hw = sum(1 for r in hi_r if r["won"]) / len(hi_r) * 100
            print(f"  {mk:<17}edge<0: {lw:5.1f}% (n={len(lo_r)})  →  edge≥5: {hw:5.1f}% (n={len(hi_r)})"
                  f"   Δ={hw - lw:+5.1f}pp")


if __name__ == "__main__":
    main()
