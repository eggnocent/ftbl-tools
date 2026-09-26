"""Sweep ridge (shrinkage) fit DC: apakah menaikkan ridge membuat bias DC <= legacy?
Metrik: bias = mean(lambda_sum) - mean(total aktual), pada match korpus per liga."""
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
LIG = ["J1 League", "2. Bundesliga", "MLS"]
RIDGES = [0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0]

db = SessionLocal()
rows = [dict(r._mapping) for r in db.execute(text("""
    SELECT m.league lg, m.home_team, m.away_team, m.match_date,
           m.home_score hs, m.away_score as_, p.reasoning r
    FROM predictions p JOIN matches m ON m.id=p.match_id
    JOIN accuracy_log a ON a.prediction_id=p.id
    WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL
      AND m.home_score IS NOT NULL""")).fetchall()]
db.close()

def _dt(v):
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v)[:19])

# legacy bias (reasoning λ_sum) per liga, pada match yg sama dgn DC tersedia
legacy = {}
for lg in LIG:
    s = [0.0, 0.0, 0]
    for r in rows:
        if r["lg"] != lg:
            continue
        lm = LM.search(r["r"] or "")
        if not lm:
            continue
        s[0] += float(lm.group(1)); s[1] += int(r["hs"]) + int(r["as_"]); s[2] += 1
    legacy[lg] = s

print(f"{'liga':<18} {'ridge':>7} {'n':>4} {'bias DC':>8} {'bias legacy':>12} {'sd_att':>7}")
dcr.DC_MAX_SCHEDULE_IMBALANCE = 6
for lg in LIG:
    for r_ in RIDGES:
        dcr._RIDGE = r_
        dcr._cache.clear()
        acc = [0.0, 0.0, 0, 0.0]
        for r in rows:
            if r["lg"] != lg:
                continue
            md = _dt(r["match_date"])
            rel = dcr.get_dc_lambdas(db, lg, r["home_team"], r["away_team"], md)
            if rel is None:
                continue
            acc[0] += rel[0] + rel[1]
            acc[1] += int(r["hs"]) + int(r["as_"])
            acc[2] += 1
        if acc[2] == 0:
            continue
        # sd_att dari fit terakhir (satu cutoff) — ambil dari cache mana pun
        fit = None
        for k, v in dcr._cache.items():
            if k[0] == lg and v[0] is not None:
                fit = v[0]; break
        sd = 0.0
        if fit and fit.get("teams"):
            atts = [a for a, _ in fit["teams"].values()]
            sd = (sum(a * a for a in atts) / len(atts)) ** 0.5
        bias_dc = acc[0] / acc[2] - acc[1] / acc[2]
        bl = legacy[lg]
        bias_leg = bl[0] / bl[2] - bl[1] / bl[2]
        print(f"{lg:<18} {r_:>7.3f} {acc[2]:>4} {bias_dc:>+8.2f} {bias_leg:>+12.2f} {sd:>7.3f}")
    print()
