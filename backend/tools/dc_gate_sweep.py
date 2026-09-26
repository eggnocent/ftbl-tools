"""Sweep ambang DC_MAX_SCHEDULE_IMBALANCE (3/4/5/6) per liga.

Untuk tiap ambang t>3: match yang SAAT INI (t=3) ditolak tapi lolos di t → ukur
mean bias DC(t) vs mean bias legacy (reasoning λ_sum) terhadap total aktual.
Tujuan: apakah ada ambang/liga dengan nilai konsisten (DC < legacy)."""
import re
import sys
from datetime import datetime

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv("/home/egnooc/Documents/footballTools/.env")

from sqlalchemy import text  # noqa: E402
from backend.models.database import SessionLocal  # noqa: E402
from backend.core.math import dc_ratings as dcr  # noqa: E402

LM = re.compile(r"λ_sum=([0-9.]+)")
LIG = ["MLS", "Russian Premier League", "2. Bundesliga", "Scottish Premiership",
       "Serie B", "J1 League", "Liga 1 Peru", "Serie A"]

db = SessionLocal()
rows = [dict(r._mapping) for r in db.execute(text("""
    SELECT m.id, m.league lg, m.home_team, m.away_team, m.match_date,
           m.home_score hs, m.away_score as_, p.reasoning r
    FROM predictions p JOIN matches m ON m.id=p.match_id
    JOIN accuracy_log a ON a.prediction_id=p.id
    WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL
      AND m.home_score IS NOT NULL""")).fetchall()]
db.close()

def _dt(v):
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v)[:19])

# per (lg, threshold): [n, sum_legacy, sum_dc, sum_actual]
acc = {}
for r in rows:
    if r["lg"] not in LIG:
        continue
    lm = LM.search(r["r"] or "")
    if not lm:
        continue
    md = _dt(r["match_date"])
    lsum_legacy = float(lm.group(1))
    actual = int(r["hs"]) + int(r["as_"])
    dcr.DC_MAX_SCHEDULE_IMBALANCE = 3
    dcr._cache.clear()
    cur = dcr.get_dc_lambdas(db, r["lg"], r["home_team"], r["away_team"], md)
    if cur is not None:
        continue  # hanya match yang SAAT INI ditolak
    for t in (4, 5, 6):
        dcr.DC_MAX_SCHEDULE_IMBALANCE = t
        dcr._cache.clear()
        rel = dcr.get_dc_lambdas(db, r["lg"], r["home_team"], r["away_team"], md)
        if rel is None:
            continue
        a = acc.setdefault((r["lg"], t), [0, 0.0, 0.0, 0.0])
        a[0] += 1
        a[1] += lsum_legacy
        a[2] += (rel[0] + rel[1])
        a[3] += actual

print(f"{'liga':<26} {'thr':>3} {'n':>4} {'bias legacy':>12} {'bias DC':>12} {'Δ':>8}  {'mean DC':>8}")
for lg in LIG:
    for t in (4, 5, 6):
        a = acc.get((lg, t))
        if not a or a[0] == 0:
            continue
        n, sl, sd, sa = a
        bl, bd = sl / n - sa / n, sd / n - sa / n
        print(f"{lg:<26} {t:>3} {n:>4} {bl:>+12.2f} {bd:>+12.2f} {bd-bl:>+8.2f}  {sd/n:>8.2f}")
    print()
