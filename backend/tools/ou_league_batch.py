"""Batch: >=2 match per liga (Tier A+B), pipeline math-only (arm aktif dari .env).
Output: per match (pick, line, edge, gated, hasil) + ringkas per liga. JSON ke stdout akhir.
"""
import json
import sys
import time

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv()
import os
os.environ["PREMATCH_TEMPORAL_GATE_OFF"] = "1"

from sqlalchemy.orm.attributes import set_committed_value  # noqa: E402
from backend.models.database import SessionLocal, Match  # noqa: E402
from backend.core.tier_a_catalog import TIER_A_LEAGUES  # noqa: E402
from backend.scraper.espn import TIER_B_LEAGUES  # noqa: E402
from backend.services.prediction_service import PredictionService  # noqa: E402

LEAGUES = [l.name for l in TIER_A_LEAGUES] + sorted(TIER_B_LEAGUES)
PER = 2

db = SessionLocal()
from sqlalchemy import text
_with_odds = {r[0] for r in db.execute(text("SELECT DISTINCT match_id FROM match_odds"))}
print(f"[i] {len(_with_odds)} match punya odds", flush=True)
out = {}
t0 = time.time()
for lg in LEAGUES:
    cand = (db.query(Match)
              .filter(Match.league == lg, Match.status == "finished", Match.home_score.isnot(None))
              .order_by(Match.match_date.desc()).limit(40).all())
    ms = [m for m in cand if m.id in _with_odds][:PER]
    if not ms:
        print(f"{lg:<26} (tak ada match finished)")
        continue
    rows = []
    for m in ms:
        mid, hs, as_ = m.id, int(m.home_score), int(m.away_score)
        total = hs + as_
        s2 = SessionLocal()
        mm = s2.query(Match).filter(Match.id == mid).first()
        orig = mm.status
        set_committed_value(mm, "status", "scheduled")
        try:
            svc = PredictionService(db=s2, model=None, log_queue=None)
            r = svc.predict_by_match_id(mid, backtest=False, use_llm_turn1=False, persist=False)
        except Exception as e:
            s2.close()
            print(f"  {lg} {mid}: ERROR {e}"); continue
        finally:
            set_committed_value(mm, "status", orig)
        s2.close()
        ou = (r.get("predictions") or {}).get("over_under") or {}
        d, ln = ou.get("prediction"), ou.get("line")
        win = None
        if d and ln is not None:
            ln = float(ln)
            win = (total > ln) if d == "Over" else ((total < ln) if d == "Under" else None)
        rows.append({"mid": mid, "score": f"{hs}-{as_}", "total": total,
                     "pick": d, "line": ln, "edge": ou.get("edge"),
                     "gated": bool(ou.get("gated")), "win": win})
        print(f"{lg:<26} {mid:>6} {hs}-{as_} tot={total:<2} -> {d} {ln} edge={ou.get('edge')} gated={bool(ou.get('gated'))} win={win}", flush=True)
    out[lg] = rows
db.close()
print("=== JSON ===")
print(json.dumps(out))
print(f"elapsed={time.time()-t0:.0f}s")
