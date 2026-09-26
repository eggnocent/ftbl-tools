"""Efek λ (gate DC 3 vs 6) -> P(Over 2.5), tanpa pipeline penuh.
Untuk match yg gate-nya FLIP (ditolak di 3, lolos di 6): bandingkan P(O2.5) dari
λ legacy (reasoning) vs λ DC(6). Home/away split current mengikuti rasio DC."""
import re
import sys
from datetime import datetime

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv("/home/egnooc/Documents/footballTools/.env")

from sqlalchemy import text  # noqa: E402
from backend.models.database import SessionLocal  # noqa: E402
from backend.core.math import dc_ratings as dcr  # noqa: E402
from backend.services.market_service import _poisson_over25  # noqa: E402

LM = re.compile(r"λ_sum=([0-9.]+)")
LIG = ["MLS", "Russian Premier League"]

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

print(f"{'liga':<22} {'n_flip':>6} {'mean Δλ':>8} {'mean |ΔP(O2.5)|':>15} {'#P-cross-50':>11}")
for lg in LIG:
    sub = [r for r in rows if r["lg"] == lg]
    dl, dp, n, ncross = 0.0, 0.0, 0, 0
    for r in sub:
        lm = LM.search(r["r"] or "")
        if not lm:
            continue
        md = _dt(r["match_date"])
        lsum_cur = float(lm.group(1))
        dcr.DC_MAX_SCHEDULE_IMBALANCE = 3
        dcr._cache.clear()
        cur = dcr.get_dc_lambdas(db, lg, r["home_team"], r["away_team"], md)
        if cur is not None:
            continue
        dcr.DC_MAX_SCHEDULE_IMBALANCE = 6
        dcr._cache.clear()
        dc = dcr.get_dc_lambdas(db, lg, r["home_team"], r["away_team"], md)
        if dc is None:
            continue
        lh, la = dc[0], dc[1]
        lsum_dc = lh + la
        p_cur = _poisson_over25(lsum_cur / 2, lsum_cur / 2)
        p_dc = _poisson_over25(lsum_dc / 2, lsum_dc / 2)
        n += 1
        dl += (lsum_dc - lsum_cur)
        dp += abs(p_dc - p_cur)
        if (p_cur - 0.5) * (p_dc - 0.5) < 0:
            ncross += 1
        if n <= 3:
            print(f"    [{lg}] cur={lsum_cur:.2f} dc={lsum_dc:.2f} Δ={lsum_dc-lsum_cur:+.2f} "
                  f"P(O2.5) {p_cur:.2f}->{p_dc:.2f}")
    if n:
        print(f"{lg:<22} {n:>6} {dl/n:>+8.2f} {100*dp/n:>14.1f}pp {ncross:>11}")
    else:
        print(f"{lg:<22} {n:>6} (tak ada flip gate)")
