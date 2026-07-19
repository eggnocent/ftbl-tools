"""
Forward-eval fix [AdjSkip-DC] (commit ceae2db, 2026-07-17 14:07 WIB) di korpus
prediksi PRODUKSI — bandingkan AH pre-fix vs post-fix saat korpus baru menumpuk.

Konteks (memory: project_adj_lambda_away_bias): _compute_adjusted_lambdas
(opponent-adjust naif) = ~52% bias supremacy away-favorite → AH Away-lay cover
53.8% (n=949, p<1e-5). Fix: saat dc_lambda aktif, nilai adj_lambda diganti raw
venue λ. Ekspektasi post-fix: (a) share pick Away-lay turun, (b) cover Away-lay
naik menuju ≥57%, (c) bias margin deep-away (recovered dari reasoning) mengecil.

Konvensi evaluasi: half-win=+0.5 / half-lose=-0.5 unit (BUKAN binary evaluator).
PRE window default mulai 2026-06-14 (era DC-ratings wired — apple-to-apple:
fix hanya mengubah match ber-dc_lambda). NT/cup di-exclude (fix liga domestik).

Jalankan: venv/bin/python -u forward_eval_adjskip.py [--pre-start 2026-06-14]
Ulangi berkala; hasil bermakna setelah POST n>=100 evaluable.
"""
import argparse
import re
import sqlite3
import statistics
from math import sqrt

FIX_TS = "2026-07-17 14:07:45"
NT_KEYS = ('World Cup', 'Nations', 'Friendl', 'Qualif', 'Copa Am', 'AFCON',
           'Asian Cup', 'EURO', 'International', 'Cup', 'Copa ', 'Pokal',
           'Libertadores', 'Sudamericana', 'Champions League', 'Europa')

U = {'WIN': 1, 'HALF-WIN': 0.5, 'PUSH': 0, 'HALF-LOSE': -0.5, 'LOSE': -1}


def outcome(side, line, hs, as_):
    gm = (hs - as_) if side == 'Home' else (as_ - hs)
    adj = gm + line
    if adj >= 0.5:
        return 'WIN'
    if adj <= -0.5:
        return 'LOSE'
    if adj == 0:
        return 'PUSH'
    return 'HALF-WIN' if adj > 0 else 'HALF-LOSE'


def wilson(p, n, z=1.96):
    lo = (p + z * z / (2 * n) - z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)
    hi = (p + z * z / (2 * n) + z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)
    return lo, hi


def load(cur, t_lo, t_hi):
    cur.execute("""
    SELECT p.match_id, p.prediction_value, p.reasoning, p.created_at,
      m.home_score, m.away_score, m.league,
      (SELECT reasoning FROM predictions p2 WHERE p2.match_id = p.match_id
         AND p2.prediction_type = 'over_under' LIMIT 1)
    FROM predictions p JOIN matches m ON p.match_id = m.id
    WHERE p.prediction_type = 'asian_handicap'
      AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL
      AND p.created_at >= ? AND p.created_at < ?
    """, (t_lo, t_hi))
    rows = []
    for mid, pv, rsn, created, hs, as_, lg, ou_r in cur.fetchall():
        if any(k in (lg or '') for k in NT_KEYS):
            continue
        m = re.match(r'(Home|Away)\s+([+-]?\d+\.?\d*)', pv or '')
        if not m:
            continue
        side, line = m.group(1), float(m.group(2))
        mm = re.search(r'margin=([+-]\d+\.?\d*); side=', rsn or '')
        sm = re.search(r'λ_sum=(\d+\.?\d*)', ou_r or '')
        rows.append(dict(
            mid=mid, side=side, line=line, hs=hs, as_=as_, lg=lg,
            oc=outcome(side, line, hs, as_),
            margin=float(mm.group(1)) if mm else None,
            lsum=float(sm.group(1)) if sm else None,
        ))
    return rows


def report(label, rows):
    print(f"\n=== {label}: {len(rows)} AH picks (liga domestik, finished) ===")
    if not rows:
        return
    # 1. share & cover Away-lay
    al = [x for x in rows if x['side'] == 'Away' and x['line'] < 0]
    print(f"  Away-lay share : {len(al)}/{len(rows)} = {len(al) / len(rows) * 100:.1f}%")
    st = [x for x in al if x['oc'] != 'PUSH']
    if st:
        p = (sum(U[x['oc']] for x in st) + len(st)) / (2 * len(st))
        lo, hi = wilson(p, len(st))
        print(f"  Away-lay cover : {p * 100:.1f}%  W95=[{lo * 100:.1f},{hi * 100:.1f}]  (n={len(st)})")
    # 2. cover keseluruhan
    st = [x for x in rows if x['oc'] != 'PUSH']
    p = (sum(U[x['oc']] for x in st) + len(st)) / (2 * len(st))
    lo, hi = wilson(p, len(st))
    print(f"  Cover ALL      : {p * 100:.1f}%  W95=[{lo * 100:.1f},{hi * 100:.1f}]")
    # 3. bias margin deep-away (recovered)
    da = [x for x in rows if x['margin'] is not None and x['margin'] < -0.5]
    if len(da) >= 10:
        mb = statistics.mean((x['hs'] - x['as_']) - x['margin'] for x in da)
        print(f"  Deep-away (margin<-0.5): n={len(da)}  margin-bias={mb:+.3f} "
              f"(pre-fix baseline ≈ +0.36 era-DC / +0.63 pre-DC)")
        both = [x for x in da if x['lsum'] is not None]
        if len(both) >= 10:
            la_bias = statistics.mean(x['as_'] - (x['lsum'] - x['margin']) / 2 for x in both)
            print(f"    λ_away-bias (recovered): {la_bias:+.3f} (baseline ≈ -0.42 era-DC)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pre-start", default="2026-06-14",
                    help="awal window PRE (default 2026-06-14, era DC-ratings)")
    ap.add_argument("--db", default="football.db")
    args = ap.parse_args()
    conn = sqlite3.connect(args.db)
    cur = conn.cursor()
    pre = load(cur, args.pre_start, FIX_TS)
    post = load(cur, FIX_TS, "2099-01-01")
    report(f"PRE-FIX ({args.pre_start} → fix)", pre)
    report("POST-FIX", post)
    if len([x for x in post if x['oc'] != 'PUSH']) < 100:
        print("\n⚠ POST n<100 evaluable — terlalu dini untuk kesimpulan; ulangi nanti.")


if __name__ == "__main__":
    main()
