"""Kenapa DC under-rate di J1/2.BL? Bandingkan mu fit vs gol aktual + spread rating."""
import math
import sys
from datetime import datetime

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from dotenv import load_dotenv
load_dotenv("/home/egnooc/Documents/footballTools/.env")

from backend.models.database import SessionLocal, Match  # noqa: E402
from backend.core.math import dc_ratings as dcr  # noqa: E402
from backend.services.team_identity_service import normalize_team_name  # noqa: E402

LIG = ["J1 League", "2. Bundesliga", "Serie A", "Serie B", "MLS", "Liga 1 Peru"]

db = SessionLocal()
for lg in LIG:
    last = (db.query(Match).filter(Match.league == lg, Match.status == "finished",
                                   Match.home_score.isnot(None))
            .order_by(Match.match_date.desc()).first())
    if not last:
        continue
    cutoff = last.match_date if isinstance(last.match_date, datetime) else datetime.fromisoformat(str(last.match_date)[:19])
    lo, _ = dcr._season_window(lg, cutoff)
    ms = (db.query(Match).filter(Match.league == lg, Match.status == "finished",
                                 Match.home_score.isnot(None), Match.away_score.isnot(None),
                                 Match.match_date < cutoff, Match.match_date >= lo).all())
    nm_map = dcr.build_identity_merge([m.home_team for m in ms] + [m.away_team for m in ms])
    rows, seen = [], set()
    for m in ms:
        kh = f"cid:{m.home_canonical_team_id}" if m.home_canonical_team_id else f"nm:{nm_map.get(m.home_team, normalize_team_name(m.home_team))}"
        ka = f"cid:{m.away_canonical_team_id}" if m.away_canonical_team_id else f"nm:{nm_map.get(m.away_team, normalize_team_name(m.away_team))}"
        fp = (kh, ka, m.match_date.date() if m.match_date else None)
        if fp in seen:
            continue
        seen.add(fp)
        rows.append((kh, ka, int(m.home_score), int(m.away_score), m.match_date))
    fit = dcr.fit_dc_ratings(rows, ref_date=cutoff) if len(rows) >= dcr._MIN_MATCHES else None
    if not fit:
        print(f"{lg:<26} fit None (n_rows={len(rows)}<{dcr._MIN_MATCHES})"); continue
    exp_mu = math.exp(fit["mu"])
    goals_per_team_actual = sum(r[2] + r[3] for r in rows) / (2 * len(rows))
    atts = [a for a, _ in fit["teams"].values()]
    sd_att = (sum(a * a for a in atts) / len(atts)) ** 0.5
    print(f"{lg:<26} n={len(rows):<4} exp(mu)={exp_mu:.2f} aktual_goal/tim={goals_per_team_actual:.2f} "
          f"home_adv={fit['home_adv']:+.3f} sd_att={sd_att:.3f} | under-est_mu={exp_mu-goals_per_team_actual:+.2f}")
db.close()
