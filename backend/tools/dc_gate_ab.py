"""A/B ambang gate DC: DC_MAX_SCHEDULE_IMBALANCE 3 vs 6.
Untuk match yang SAAT INI ditolak (cur=None) tapi lolos bila dilonggarkan (rel ada):
bandingkan bias |λ_sum − total_aktual| antara λ legacy (reasoning) vs λ DC (relaxed)."""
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
LIG = ["MLS", "Russian Premier League", "2. Bundesliga", "Scottish Premiership", "Serie B"]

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

stats = {}
for r in rows:
    if r["lg"] not in LIG:
        continue
    lm = LM.search(r["r"] or "")
    if not lm:
        continue
    md = _dt(r["match_date"])
    lsum_cur = float(lm.group(1))
    actual = int(r["hs"]) + int(r["as_"])
    key = (r["lg"], md.strftime("%Y-%m-%d"))
    # current (threshold default 3)
    dcr.DC_MAX_SCHEDULE_IMBALANCE = 3
    dcr._cache.clear()
    cur = dcr.get_dc_lambdas(db, r["lg"], r["home_team"], r["away_team"], md)
    # relaxed (threshold 6)
    dcr.DC_MAX_SCHEDULE_IMBALANCE = 6
    dcr._cache.clear()
    rel = dcr.get_dc_lambdas(db, r["lg"], r["home_team"], r["away_team"], md)
    if cur is None and rel is not None:
        s = stats.setdefault(r["lg"], {"n": 0, "bias_legacy": 0.0, "bias_dc": 0.0,
                                       "s_legacy": 0.0, "s_dc": 0.0, "s_actual": 0.0})
        s["n"] += 1
        lsum_dc = rel[0] + rel[1]
        s["bias_legacy"] += abs(lsum_cur - actual)
        s["bias_dc"] += abs(lsum_dc - actual)
        s["s_legacy"] += lsum_cur
        s["s_dc"] += lsum_dc
        s["s_actual"] += actual

print(f"{'liga':<26} {'n':>5} {'mean legacy':>12} {'mean DC(6)':>12} {'mean aktual':>12} {'biasL':>7} {'biasD':>7}")
for lg, s in sorted(stats.items()):
    if not s["n"]:
        continue
    ml, md, ma = s["s_legacy"] / s["n"], s["s_dc"] / s["n"], s["s_actual"] / s["n"]
    print(f"{lg:<26} {s['n']:>5} {ml:>12.2f} {md:>12.2f} {ma:>12.2f} {ml-ma:>+7.2f} {md-ma:>+7.2f}")
