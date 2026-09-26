"""Seberapa sering fit DC DITOLAK per liga (→ λ legacy)? Sampel per match-date."""
import sys
from datetime import datetime

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv("/home/egnooc/Documents/footballTools/.env")

from backend.models.database import SessionLocal, Match  # noqa: E402
from backend.core.math import dc_ratings as dcr  # noqa: E402

LIG = ["MLS", "Liga 1 Peru", "Russian Premier League", "Scottish Premiership",
       "2. Bundesliga", "Serie B", "J1 League"]

db = SessionLocal()
for lg in LIG:
    ms = (db.query(Match).filter(Match.league == lg, Match.status == "finished",
                                 Match.home_score.isnot(None))
            .order_by(Match.match_date).all())
    seen, ok, none, errs = {}, 0, 0, {}
    for m in ms[-40:]:
        md = m.match_date if isinstance(m.match_date, datetime) else datetime.fromisoformat(str(m.match_date)[:19])
        k = md.strftime("%Y-%m-%d")
        if k in seen:
            r = seen[k]
        else:
            try:
                r = dcr.get_dc_lambdas(db, lg, m.home_team, m.away_team, md)
            except Exception as e:
                r = ("ERR", str(e)[:40])
            seen[k] = r
        if r is None:
            none += 1
        elif isinstance(r, tuple) and r and r[0] == "ERR":
            errs[r[1]] = errs.get(r[1], 0) + 1
        else:
            ok += 1
    tot = ok + none + sum(errs.values())
    print(f"{lg:<26} cutoffs={len(seen):<3} DC_ok={ok:<4} DC_reject={none:<4} err={sum(errs.values())} {list(errs)[:1]}")
db.close()
